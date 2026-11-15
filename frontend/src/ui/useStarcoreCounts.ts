import { useEffect,useState } from "react";
import {getStarcoreCounts,type StarcoreCounts} from "../api";
export function useStarcoreCounts(){
 const [counts,setCounts]=useState<StarcoreCounts|null>(null);
 useEffect(()=>{let disposed=false,timer=0,generation=0;let request:AbortController|null=null;
  const load=async()=>{const current=++generation;window.clearTimeout(timer);if(document.visibilityState!=="visible")return;request?.abort();request=new AbortController();try{const next=await getStarcoreCounts(request.signal);if(!disposed&&current===generation&&next?.reply&&next.action&&next.recovered)setCounts(next);}catch{/* Preserve last known counts. */}finally{if(!disposed&&current===generation)timer=window.setTimeout(load,20000);}};
  void load();document.addEventListener("visibilitychange",load);window.addEventListener("aevora-notifications-changed",load);window.addEventListener("aevora-notifications-refresh",load);
  return()=>{disposed=true;window.clearTimeout(timer);request?.abort();document.removeEventListener("visibilitychange",load);window.removeEventListener("aevora-notifications-changed",load);window.removeEventListener("aevora-notifications-refresh",load);};},[]);
 return counts;
}
