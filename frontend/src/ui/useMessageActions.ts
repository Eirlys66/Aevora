import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { deleteChatMessage, type DailyMessage, type TurnOperation } from "../api/chat";
import { newIdempotencyKey } from "../api/client";
import { reference, type DispatchMessage, type OperationName } from "../components/MessageActions";

export function useMessageActions(args: {
  cid: string; busy: boolean; messages: DailyMessage[];
  run: (content:string,key:string,skip:boolean,assets:string[],op?:TurnOperation)=>Promise<void>;
  jump: (cid:string,id:string)=>Promise<void>;
  error: (message:string|null)=>void;
  refresh: (cid:string)=>Promise<void>;
  remove: (id:string)=>void;
  begin: ()=>void;
  end: ()=>void;
  completed: (message: DailyMessage)=>void;
}) {
  const {cid,busy} = args;
  const [quote,setQuote] = useState<DailyMessage|null>(null);
  const [edit,setEdit] = useState<DailyMessage|null>(null);
  const current = useRef(args);
  const lock = useRef(false);
  const editRequest = useRef("");
  const visit = useRef(0);
  useLayoutEffect(() => { current.current = args; });
  useLayoutEffect(() => {
    visit.current++;
    lock.current = false;
    setQuote(null); setEdit(null);
  },[cid]);
  async function replace(m: DailyMessage, action:OperationName, text=m.content,
    assets=m.assets?.map(a=>a.asset_id) ?? [], topics=m.topic_ids ?? []) {
    if (!m.turn_version || m.conversation_id!==cid || lock.current || busy) return;
    const generation = visit.current;
    lock.current = true;
    args.begin();
    let saved = false;
    try {
      const id = newIdempotencyKey();
      const fresh = action==="edit_resend" && editRequest.current
        ? args.messages.find(v=>v.id===m.id && v.failed_operation===editRequest.current) : null;
      if (action==="edit_resend") editRequest.current = id;
      await args.run(text,id,false,assets,{action,turn_id:m.turn_id,
        turn_version:fresh?.turn_version ?? m.turn_version,topic_ids:topics});
      if (visit.current !== generation) return;
      saved = true;
      setEdit(null);
      args.completed(m);
    } catch (e) {
      if (visit.current === generation) args.error(e instanceof Error ? e.message : "未能完成，原消息已保留");
    } finally {
      if (visit.current === generation) {
        try { await args.refresh(cid); }
        catch { if (visit.current === generation) args.error(saved ? "已保存，刷新后查看新回复" : "请刷新核对本轮状态"); }
        if (visit.current === generation) { lock.current = false; args.end(); }
      }
    }
  }
  const handler = useRef<DispatchMessage>(()=>{});
  useLayoutEffect(() => {
    handler.current = (cmd,m,error) => {
      if (m.conversation_id!==cid) return;
      if (cmd==="error") return args.error(error ?? "操作未完成");
      if (cmd==="locate" && m.quote && !m.quote.unavailable) {void args.jump(cid,m.quote.id); return;}
      if (busy || lock.current || edit) return;
      if (cmd==="quote") {
        setQuote(m);
        document.querySelector<HTMLTextAreaElement>(".daily-composer textarea")?.focus();
      } else if (cmd==="edit") { editRequest.current=""; setEdit(m); }
      else if (cmd==="delete") {
        const generation=visit.current;
        lock.current=true;
        void deleteChatMessage(cid,reference(m)).then(()=>{
          if (visit.current!==generation) return;
          current.current.remove(m.id);
          if (quote?.id===m.id) setQuote(null);
        }).catch(e=>{if (visit.current===generation) args.error(e.message);})
          .finally(()=>{if (visit.current===generation) lock.current=false;});
      } else if (cmd==="regenerate" || cmd==="retry") {
        const u = args.messages.find(item=>item.turn_id===m.turn_id && item.role==="user");
        if (!u || u.turn_version!==m.turn_version) {
          args.error("请先加载本轮提问后再试"); return;
        }
        void replace(u,cmd);
      }
    };
  });
  const dispatch = useCallback<DispatchMessage>((...values)=>handler.current(...values),[]);
  const context = useMemo(()=>({dispatch,busy:busy||!!edit}),[dispatch,busy,edit]);
  return {context,quote,setQuote,edit,setEdit,replace};
}
