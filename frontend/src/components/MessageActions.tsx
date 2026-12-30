import { createContext, useContext, useEffect, useRef, useState, type PointerEvent } from "react";
import { createPortal } from "react-dom";
import type { DailyMessage, MessageRef, TurnOperation } from "../api/chat";
import "./messageActions.css";

type Command = "quote" | "locate" | "delete" | "edit" | "retry" | "regenerate" | "error";
export type DispatchMessage = (command: Command, message: DailyMessage, error?: string) => void;
export const ActionContext = createContext<{dispatch: DispatchMessage; busy: boolean}>({dispatch: () => {}, busy: false});
export function reference(m: DailyMessage): MessageRef {
  if (!m.fingerprint || m.role === "system") throw Error("请刷新消息后再试");
  return {id: m.id, role: m.role, fingerprint: m.fingerprint};
}

export function useMessageMenu(m: DailyMessage) {
  const {dispatch, busy} = useContext(ActionContext);
  const [open, setOpen] = useState(false);
  const timer = useRef<number>();
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = () => window.clearTimeout(timer.current);
  useEffect(() => cancel, []);
  function down(e: PointerEvent) {
    cancel();
    if (e.pointerType !== "touch" || !e.isPrimary ||
      (e.target as Element).closest("button,a,pre,code,input,summary,img,video,details") || getSelection()?.toString()) return;
    timer.current = window.setTimeout(() => {
      if (!getSelection()?.toString()) setOpen(true);
    }, 460);
  }
  function close() {
    setOpen(false);
    requestAnimationFrame(() => {
      if (document.activeElement === document.body) trigger.current?.focus({preventScroll:true});
    });
  }
  return {
    gesture: {onPointerDown:down, onPointerMove:cancel, onPointerCancel:cancel, onPointerUp:cancel, onPointerLeave:cancel},
    controls: <>
      <button ref={trigger} className="message-more" aria-label="更多消息操作" aria-haspopup="dialog"
        onClick={() => setOpen(true)}>•••</button>
      {open && createPortal(<ActionMenu m={m} busy={busy} close={close} dispatch={dispatch}/>, document.body)}
    </>,
    quoted: m.quote && (m.quote.unavailable
      ? <div className="message-quote">原消息已不可用</div>
      : <button className="message-quote" onClick={() => dispatch("locate",m)}>
        <b>{m.quote.role === "user" ? "你" : "人格"}</b>　{m.quote.preview}{m.quote.truncated && "…"}</button>),
    retry: m.turn_version && <button className="message-retry" disabled={busy || !!m.retry_blocked}
      onClick={() => dispatch("retry",m)}>{m.retry_blocked || "重试"}</button>,
  };
}

function ActionMenu({m, busy, close, dispatch}: {
  m: DailyMessage; busy: boolean; close: () => void; dispatch: DispatchMessage;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const pressedInside = useRef(false);
  const [confirm, setConfirm] = useState(false);
  useEffect(() => {
    const dialog = modal.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  function dismiss() {
    modal.current?.close();
    close();
  }
  function choose(command: Command) {
    dismiss();
    dispatch(command, m);
  }
  async function copy() {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(m.content);
      else {
        const el = document.createElement("textarea");
        el.value = m.content;
        modal.current!.append(el);
        el.select();
        try { if (!document.execCommand("copy")) throw Error(); } finally { el.remove(); }
      }
    } catch { dispatch("error", m, "复制失败，请选中文字复制"); }
    close();
  }
  const reason = busy ? "当前操作结束后可用" : m.blocked;
  return <dialog ref={modal} aria-label="消息操作" className="message-menu" onCancel={dismiss}
    onPointerDownCapture={() => {pressedInside.current = true;}}
    onClickCapture={e => {
      // Touch release after opening a sheet can synthesize a click beneath the finger.
      if (e.detail && !pressedInside.current) { e.preventDefault(); e.stopPropagation(); }
      pressedInside.current = false;
    }}
    onClick={e => {if (e.target === e.currentTarget) dismiss();}}>
    <div>
      {confirm ? <>
        <strong>删除这条消息？</strong>
        <p>从聊天和后续对话上下文移除这条消息。已有记忆仍可能被召回，已执行的操作不会撤销。</p>
        {m.reading_invitation && <p>删除聊天消息不会撤回邀请，仍可在共读邀请簿查看。</p>}
        <button className="message-danger" disabled={busy} onClick={() => choose("delete")}>确认删除</button>
      </> : <>
        {m.content && <button onClick={copy}>复制</button>}
        {m.fingerprint && <button disabled={busy} onClick={() => choose("quote")}>引用回复</button>}
        {m.turn_version && <button disabled={!!reason} onClick={() => choose(m.role === "user" ? "edit" : "regenerate")}>
          {m.role === "user" ? "编辑并重发" : "重新生成"}</button>}
        {reason && <small>{reason}</small>}
        {m.fingerprint && <button className="message-danger" disabled={busy} onClick={() => setConfirm(true)}>删除</button>}
      </>}
      <button onClick={dismiss}>取消</button>
    </div>
  </dialog>;
}

export function EditComposer({message, busy, cancel, submit, stop}: {
  message: DailyMessage; busy: boolean; cancel: () => void; stop: () => void;
  submit: (text: string, assets: string[], topics: string[]) => void;
}) {
  const [text,setText] = useState(message.content);
  const [assets,setAssets] = useState(message.assets ?? []);
  const [topics,setTopics] = useState(message.topic_ids ?? []);
  return <form className="daily-composer edit-composer" onSubmit={e => {
    e.preventDefault();
    if (!busy && (text.trim() || assets.length)) submit(text.trim(), assets.map(a => a.asset_id), topics);
  }}>
    <div className="message-draft-bar">编辑上一条消息<button type="button" disabled={busy} onClick={cancel}>取消编辑</button></div>
    {assets.map(a => <button key={a.asset_id} type="button" disabled={busy}
      onClick={() => setAssets(assets.filter(i => i !== a))}>{a.original_filename || "附件"} ×</button>)}
    {topics.map(t => <button key={t} type="button" disabled={busy}
      onClick={() => setTopics(topics.filter(i => i !== t))}>@{message.topic_labels?.[t] || t} ×</button>)}
    <textarea autoFocus aria-label="编辑消息内容" disabled={busy} rows={3} value={text} maxLength={20000}
      onChange={e => setText(e.target.value)}/>
    <div className="daily-composer-foot"><small>成功后替换本轮提问和回答</small>
      {busy ? <button type="button" onClick={stop}>停止</button> :
        <button className="daily-primary" disabled={!text.trim() && !assets.length}>编辑并重发</button>}</div>
  </form>;
}

export type OperationName = TurnOperation["action"];
