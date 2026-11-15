import { useEffect } from "react";
import { seeAssistantReplies } from "../api";

/** A saved reply is read only after it is exposed in the foreground conversation.
 * Large messages count when their bottom is reached. An overlay/hidden tab stops observation.
 */
export function useSeenReplies(conversation:string, messageIds:string[], enabled:boolean) {
  const key=messageIds.join("\n");
  useEffect(()=>{
    if(!conversation||!enabled||!key)return;
    const controller=new AbortController(), pending=new Set<string>(), acknowledged=new Set<string>();
    let timer=0,disposed=false,sending=false;
    const flush=async()=>{
      if(disposed||sending||document.visibilityState!=="visible"||!document.hasFocus())return;
      const ids=Array.from(pending).slice(0,100);if(!ids.length)return;
      sending=true;
      try{await seeAssistantReplies(conversation,ids,controller.signal);if(!disposed){ids.forEach(id=>{pending.delete(id);acknowledged.add(id);});window.dispatchEvent(new Event("aevora-notifications-changed"));}}
      catch{/* Keep pending; a focused page retries without dropping unread replies. */}
      finally{sending=false;if(!disposed&&pending.size)timer=window.setTimeout(flush,3000);}
    };
    const observer=new IntersectionObserver(entries=>{
      for(const entry of entries){const id=(entry.target as HTMLElement).dataset.seenReply;if(!id)continue;
        if(entry.isIntersecting&&!acknowledged.has(id))pending.add(id);else pending.delete(id);}
      window.clearTimeout(timer);timer=window.setTimeout(flush,650);
    },{threshold:1});
    const elements=messageIds.map(id=>document.querySelector<HTMLElement>(`[data-seen-reply="${CSS.escape(id)}"]`)).filter((e):e is HTMLElement=>!!e);
    const reconnect=()=>{elements.forEach(e=>{observer.unobserve(e);observer.observe(e);});window.clearTimeout(timer);timer=window.setTimeout(flush,650);};
    elements.forEach(e=>observer.observe(e));document.addEventListener("visibilitychange",reconnect);window.addEventListener("focus",reconnect);
    return()=>{disposed=true;observer.disconnect();controller.abort();window.clearTimeout(timer);document.removeEventListener("visibilitychange",reconnect);window.removeEventListener("focus",reconnect);};
  },[conversation,key,enabled]);
}
