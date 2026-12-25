import {useEffect, useRef, useState} from 'react';
import { notifyStarcoreChanged } from './useStarcoreCounts';

type Item = {id:string|number;read_at:string|null;updated_at:string};
type Page<T,C> = {items:T[];next_before:C|null};

/** Polls preserve older pages; mutations invalidate any pre-read HTTP snapshot. */
export function useNotificationFeed<T extends Item,C>(fetchPage:(before?:C,signal?:AbortSignal)=>Promise<Page<T,C>>) {
  const [items,setItems]=useState<T[]>([]),[cursor,setCursor]=useState<C|null>(null);
  const [busy,setBusy]=useState(true),[reading,setReading]=useState(false),[error,setError]=useState('');
  const [hasUpdates,setHasUpdates]=useState(false);
  const state=useRef({generation:0,expanded:false,disposed:false,reading:false,head:'',items:[] as T[],cursor:null as C|null,request:null as AbortController|null});
  const fetchRef=useRef(fetchPage);fetchRef.current=fetchPage;
  const load=async(mode:'latest'|'more'|'poll'='latest')=>{
    const s=state.current;if(s.reading||s.disposed)return;
    if(mode==='more'&&!s.cursor)return;
    s.request?.abort();const controller=new AbortController();s.request=controller;
    const generation=++s.generation;
    if(mode==='more')s.expanded=true;
    setBusy(true);setError('');
    try {
      const page=await fetchRef.current(mode==='more'?s.cursor??undefined:undefined,controller.signal);
      if(s.disposed||generation!==s.generation)return;
      if(mode==='poll'&&s.expanded){
        setHasUpdates(JSON.stringify(page.items)!==s.head);
      }else{
        s.items=mode==='more'?[...s.items,...page.items.filter(n=>!s.items.some(old=>old.id===n.id))]:page.items;
        s.cursor=page.next_before;setItems(s.items);setCursor(s.cursor);
        if(mode!=='more')s.head=JSON.stringify(page.items);
        if(mode==='latest'){s.expanded=false;setHasUpdates(false);}
      }
    }catch{if(!controller.signal.aborted&&!s.disposed&&generation===s.generation)setError('暂时无法读取这组动态，请重试。');}
    finally{if(!s.disposed&&generation===s.generation)setBusy(false);}
  };
  const loadRef=useRef(load);loadRef.current=load;
  useEffect(()=>{
    const s=state.current;s.disposed=false;
    const poll=()=>{if(document.visibilityState==='visible')void loadRef.current('poll');};
    const manual=()=>{if(document.visibilityState==='visible')void loadRef.current('latest');};
    void loadRef.current();const timer=window.setInterval(poll,20000);
    document.addEventListener('visibilitychange',poll);window.addEventListener('focus',poll);
    window.addEventListener('aevora-notifications-changed',poll);window.addEventListener('aevora-notifications-refresh',manual);
    return()=>{s.disposed=true;s.generation++;s.request?.abort();window.clearInterval(timer);
      document.removeEventListener('visibilitychange',poll);window.removeEventListener('focus',poll);
      window.removeEventListener('aevora-notifications-changed',poll);window.removeEventListener('aevora-notifications-refresh',manual);};
  },[]);
  const mark=async(selected:T[],write:(chunk:T[])=>Promise<unknown>)=>{
    const s=state.current;if(s.reading||s.disposed||!selected.length)return;
    s.reading=true;++s.generation;s.request?.abort();setBusy(false);setReading(true);setError('');
    try{
      for(let i=0;i<selected.length;i+=100){
        const chunk=selected.slice(i,i+100);await write(chunk);
        if(s.disposed)return;
        const ids=new Set(chunk.map(n=>n.id));
        s.items=s.items.map(n=>ids.has(n.id)?{...n,read_at:n.read_at??new Date().toISOString()}:n);setItems(s.items);
      }
      s.reading=false;
      notifyStarcoreChanged();
    }catch{if(!s.disposed)setError('未能确认全部已读，请重试。任务状态没有改变。');}
    finally{s.reading=false;if(!s.disposed)setReading(false);}
  };
  return {items,cursor,busy,reading,error,hasUpdates,load,mark};
}
